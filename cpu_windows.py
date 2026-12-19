#!/usr/bin/env python3
"""Compare cgroup v2 CPU counters over time, using a replay or two local reads."""

import argparse
from itertools import pairwise
import json
import os
from pathlib import Path
import sys
import time


COUNTERS = ("usage_usec", "nr_periods", "nr_throttled")
FIELDS = {"at_usec", "cpu.max", *COUNTERS}


class SampleError(ValueError):
    """A diagnostic that is safe to print without exposing local data."""


def unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise SampleError("Duplicate metric in snapshot.")
        result[name] = value
    return result


def parse_limit(value):
    """Return the local quota and period in microseconds. None means 'max'."""
    parts = value.split() if isinstance(value, str) else []
    if len(parts) != 2:
        raise SampleError("Expected quota and period in cpu.max.")
    quota, period = parts
    numbers = [period] if quota == "max" else parts
    for number in numbers:
        if not (number.isascii() and number.isdecimal() and 0 < int(number) < 2**64):
            raise SampleError("Expected positive cpu.max values or a max quota.")
    return (None if quota == "max" else int(quota)), int(period)


def read_sample(directory):
    limit = (directory / "cpu.max").read_text(encoding="ascii").strip()
    fields = {}
    for line in (directory / "cpu.stat").read_text(encoding="ascii").splitlines():
        parts = line.split()
        if not parts or parts[0] not in COUNTERS:
            continue
        if len(parts) != 2 or parts[0] in fields or not parts[1].isdecimal():
            raise SampleError("Invalid or duplicate cpu.stat counter.")
        fields[parts[0]] = int(parts[1])
    return {"at_usec": time.monotonic_ns() // 1000, "cpu.max": limit, **fields}


def collect(directory):
    """Detect common cases of a service being recreated during the sample."""
    original = directory.stat()
    first = read_sample(directory)
    time.sleep(2)
    second = read_sample(directory)
    if not os.path.samestat(directory.stat(), original):
        raise SampleError("Cgroup directory changed. Take a fresh baseline.")
    return [first, second]


def compare(samples):
    if not isinstance(samples, list) or len(samples) < 2:
        raise SampleError("Supply at least two samples for the same cgroup.")
    for row in samples:
        if not isinstance(row, dict) or set(row) != FIELDS:
            raise SampleError("Incomplete or extra fields. Check the CPU controller and sample format.")
        if any(type(row[k]) is not int or not 0 <= row[k] < 2**64 for k in (*COUNTERS, "at_usec")):
            raise SampleError("Timestamps and counters must be nonnegative integers.")

    quota, period = parse_limit(samples[0]["cpu.max"])
    limit_cpus = quota / period if quota is not None else None
    windows = []
    for before, after in pairwise(samples):
        if parse_limit(after["cpu.max"]) != (quota, period):
            raise SampleError("cpu.max changed. Start a new series at the change.")
        elapsed = after["at_usec"] - before["at_usec"]
        if elapsed <= 0:
            raise SampleError("Sample times must increase.")
        delta = {key: after[key] - before[key] for key in COUNTERS}
        if min(delta.values()) < 0:
            raise SampleError("Counter decreased. Check for a restart and take a fresh baseline.")
        if quota is None and delta["nr_throttled"]:
            raise SampleError("Throttling increased with a max quota. Verify the sample history.")
        windows.append({
            "elapsed_usec": elapsed,
            "limit_cpus": limit_cpus,
            "average_cpus": delta["usage_usec"] / elapsed,
            "periods": delta["nr_periods"],
            "throttles": delta["nr_throttled"],
        })
    return windows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path, help="JSON array of readings")
    source.add_argument("--cgroup", type=Path, help="Authorized cgroup v2 directory, sampled for 2s")
    args = parser.parse_args()
    try:
        if args.snapshot:
            samples = json.loads(
                args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique_fields
            )
        else:
            samples = collect(args.cgroup)
        windows = compare(samples)
    except SampleError as error:
        print(error, file=sys.stderr)
        return 2
    except (ValueError, OSError, RecursionError):
        print("Cannot read the CPU data. Check format, controller and permissions.", file=sys.stderr)
        return 2

    print("window  seconds  limit_cpus  avg_cpus  periods  new_throttles  result")
    for index, row in enumerate(windows, 1):
        limit = row["limit_cpus"]
        label = "max" if limit is None else f"{limit:.3f}"
        result = "REVIEW" if row["throttles"] else "NO_INCREASE"
        print(f'{index:6}  {row["elapsed_usec"] / 1e6:7.3f}  {label:>10}  '
              f'{row["average_cpus"]:8.3f}  {row["periods"]:7}  {row["throttles"]:13}  {result}')
    return int(any(row["throttles"] for row in windows))


if __name__ == "__main__":
    raise SystemExit(main())
