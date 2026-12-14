#!/usr/bin/env python3
"""Read-only Linux resource-health audit, or evaluate a JSON lab snapshot."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, fields
import json
import math
import os
from pathlib import Path
import sys
from typing import Mapping


INODE_METRIC = "filesystem_inode_used_percent"
INODE_FIELDS = {"filesystem_total_inodes", "filesystem_free_inodes"}


@dataclass(frozen=True)
class Snapshot:
    logical_cpus: int
    load_1m: float
    memory_total_bytes: int
    memory_available_bytes: int
    filesystem_total_bytes: int
    filesystem_used_bytes: int
    filesystem_total_inodes: int | None = None
    filesystem_free_inodes: int | None = None

    @classmethod
    def from_mapping(cls, data: Mapping) -> "Snapshot":
        names = {f.name for f in fields(cls)}
        if not isinstance(data, Mapping) or set(data) not in (names, names - INODE_FIELDS):
            raise ValueError("Snapshot requires the documented metrics and optionally both inode counts.")
        for name in ("logical_cpus", "memory_total_bytes", "filesystem_total_bytes"):
            if type(data[name]) is not int or data[name] < 1:
                raise ValueError(f"{name} must be a positive integer.")
        for name, total in (
            ("memory_available_bytes", "memory_total_bytes"),
            ("filesystem_used_bytes", "filesystem_total_bytes"),
        ):
            if type(data[name]) is not int or not 0 <= data[name] <= data[total]:
                raise ValueError(f"{name} must be between zero and its total.")
        if "filesystem_total_inodes" in data:
            total_inodes = data["filesystem_total_inodes"]
            free_inodes = data["filesystem_free_inodes"]
            if type(total_inodes) is not int or total_inodes <= 0:
                raise ValueError("filesystem_total_inodes must be a positive integer.")
            if type(free_inodes) is not int or not 0 <= free_inodes <= total_inodes:
                raise ValueError("filesystem_free_inodes must be between zero and its total.")
        load = data["load_1m"]
        if type(load) not in (int, float) or not math.isfinite(load) or load < 0:
            raise ValueError("load_1m must be finite and nonnegative.")
        return cls(**data)


DEFAULT_THRESHOLDS = {
    "load_per_cpu": {"warning": 1.0, "critical": 2.0},
    "memory_busy_percent": {"warning": 80, "critical": 90},
    "filesystem_used_percent": {"warning": 80, "critical": 90},
    INODE_METRIC: {"warning": 80, "critical": 90},
}
UNITS = {
    "load_per_cpu": "load/CPU",
    "memory_busy_percent": "%",
    "filesystem_used_percent": "%",
    INODE_METRIC: "%",
}
FOLLOW_UP = {
    "load_per_cpu": "Inspect CPU and I/O demand with uptime, top and vmstat; compare with baseline.",
    "memory_busy_percent": "Review free -h, memory pressure and high-memory processes; compare trends.",
    "filesystem_used_percent": "Inspect df -h and authorized disk-usage summaries; do not remove files without review.",
    INODE_METRIC: "Check df -i on the affected filesystem and investigate small-file growth in approved directories.",
}
SEVERITY = {"ok": 0, "warning": 1, "critical": 2}


def validate_thresholds(data: Mapping) -> dict:
    metrics = set(DEFAULT_THRESHOLDS)
    if not isinstance(data, Mapping) or set(data) not in (metrics, metrics - {INODE_METRIC}):
        raise ValueError("Provide thresholds for the three core metrics; inode thresholds are optional.")
    normalized = {}
    for metric, values in data.items():
        if not isinstance(values, Mapping) or set(values) != {"warning", "critical"}:
            raise ValueError(f"Invalid threshold keys for {metric}.")
        warn, crit = values["warning"], values["critical"]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (warn, crit)):
            raise ValueError(f"Thresholds must be finite numbers for {metric}.")
        if not 0 < warn < crit or (metric.endswith("_percent") and crit > 100):
            raise ValueError(f"Thresholds out of range for {metric}.")
        normalized[metric] = {"warning": warn, "critical": crit}
    return normalized


def parse_meminfo(text: str) -> tuple[int, int]:
    """Read Linux MemTotal and MemAvailable (kB) as bytes; never guess a missing metric."""
    found = {}
    for line in text.splitlines():
        name, separator, remainder = line.partition(":")
        if separator and name in {"MemTotal", "MemAvailable"}:
            parts = remainder.split()
            if name in found or len(parts) != 2 or parts[1] != "kB":
                raise ValueError("Invalid or duplicate /proc/meminfo metric.")
            try:
                found[name] = int(parts[0]) * 1024
            except ValueError as exc:
                raise ValueError("Invalid memory metric.") from exc
    if set(found) != {"MemTotal", "MemAvailable"}:
        raise ValueError("Required memory metrics are unavailable.")
    total, available = found["MemTotal"], found["MemAvailable"]
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("Inconsistent memory metrics.")
    return total, available


def collect(filesystem: Path) -> Snapshot:
    if not sys.platform.startswith("linux"):
        raise ValueError("Live collection requires Linux; use --snapshot on another OS.")
    memory_total, memory_available = parse_meminfo(Path("/proc/meminfo").read_text(encoding="ascii"))
    disk = os.statvfs(filesystem)
    cpus = os.cpu_count()
    if cpus is None:
        raise ValueError("Logical CPU count is unavailable.")
    data = {
        "logical_cpus": cpus,
        "load_1m": os.getloadavg()[0],
        "memory_total_bytes": memory_total,
        "memory_available_bytes": memory_available,
        "filesystem_total_bytes": disk.f_blocks * disk.f_frsize,
        "filesystem_used_bytes": (disk.f_blocks - disk.f_bfree) * disk.f_frsize,
    }
    if disk.f_files > 0 and 0 <= disk.f_ffree <= disk.f_files:
        data["filesystem_total_inodes"] = disk.f_files
        data["filesystem_free_inodes"] = disk.f_ffree
    return Snapshot.from_mapping(data)


def evaluate(snapshot: Snapshot, thresholds: Mapping = DEFAULT_THRESHOLDS) -> dict:
    thresholds = {**DEFAULT_THRESHOLDS, **validate_thresholds(thresholds)}
    values = {
        "load_per_cpu": snapshot.load_1m / snapshot.logical_cpus,
        "memory_busy_percent": 100 * (snapshot.memory_total_bytes - snapshot.memory_available_bytes) / snapshot.memory_total_bytes,
        "filesystem_used_percent": 100 * snapshot.filesystem_used_bytes / snapshot.filesystem_total_bytes,
    }
    if snapshot.filesystem_total_inodes is not None and snapshot.filesystem_free_inodes is not None:
        used_inodes = snapshot.filesystem_total_inodes - snapshot.filesystem_free_inodes
        values[INODE_METRIC] = 100 * used_inodes / snapshot.filesystem_total_inodes
    checks = []
    for metric, value in values.items():
        limits = thresholds[metric]
        status = "critical" if value >= limits["critical"] else "warning" if value >= limits["warning"] else "ok"
        checks.append({
            "metric": metric,
            "value": round(value, 2),
            "unit": UNITS[metric],
            "status": status,
            "warning_at": limits["warning"],
            "critical_at": limits["critical"],
            "next_check": "Record trend and baseline." if status == "ok" else FOLLOW_UP[metric],
        })
    overall = max((item["status"] for item in checks), key=SEVERITY.__getitem__)
    return {"overall": overall, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path, help="JSON metric snapshot")
    source.add_argument("--collect", action="store_true", help="Collect read-only local Linux metrics")
    parser.add_argument("--filesystem", type=Path, help="Local filesystem path to measure (default /)")
    parser.add_argument("--thresholds", type=Path, help="Optional JSON threshold configuration")
    args = parser.parse_args(argv)
    if args.filesystem is not None and not args.collect:
        parser.error("--filesystem requires --collect")
    try:
        thresholds = DEFAULT_THRESHOLDS
        if args.thresholds:
            thresholds = validate_thresholds(json.loads(args.thresholds.read_text(encoding="utf-8")))
        snapshot = collect(args.filesystem or Path("/")) if args.collect else Snapshot.from_mapping(
            json.loads(args.snapshot.read_text(encoding="utf-8"))
        )
        report = evaluate(snapshot, thresholds)
        if args.collect and snapshot.filesystem_total_inodes is None:
            report["unavailable_metrics"] = [INODE_METRIC]
    except (OSError, ValueError, OverflowError, TypeError):
        # Never echo source paths, machine identifiers, or raw input in error reports.
        print("Input unavailable or invalid. Check the documented metric schema, thresholds and permissions.", file=sys.stderr)
        return 2
    report["mode"] = "local_linux" if args.collect else "snapshot"
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["overall"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
