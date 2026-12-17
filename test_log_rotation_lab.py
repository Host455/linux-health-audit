"""Integration tests for the disposable Linux log writer."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("log_rotation_lab.sh").resolve()
BASH = shutil.which("bash")


@unittest.skipUnless(sys.platform == "linux" and BASH, "requires Linux and Bash")
class LogRotationTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="rotation lab ")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.temp = self.root / "work files"
        self.temp.mkdir()

    def run_lab(self, *args, path=os.defpath):
        result = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=self.root,
            env={"PATH": path, "TMPDIR": str(self.temp), "LC_ALL": "C"},
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(list(self.temp.iterdir()), [], "lab left temporary files")
        return result

    def test_stale_writer_survives_rename_and_unlink(self):
        result = self.run_lab("stale")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual([line.split() for line in lines[:-1]], [
            ["stage", "path_bytes", "writer_bytes", "links", "same_file"],
            ["initial", "4096", "4096", "1", "yes"],
            ["rotated", "0", "4096", "1", "no"],
            ["unlinked", "0", "4096", "0", "no"],
            ["after_write", "0", "4104", "0", "no"],
        ])
        self.assertEqual(lines[-1], "REVIEW: event-2 is missing from app.log")

    def test_reopen_changes_delivery_after_identical_rotation(self):
        stale = self.run_lab("stale")
        fixed = self.run_lab("reopen")
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertEqual(fixed.stderr, "")
        lines = fixed.stdout.splitlines()
        self.assertEqual(lines[:-2], stale.stdout.splitlines()[:-2])
        self.assertEqual(lines[-2].split(), ["after_write", "8", "8", "1", "yes"])
        self.assertEqual(lines[-1], "OK: event-2 reached app.log")

    def test_never_modifies_nearby_files(self):
        logs = [self.root / "app.log", self.root / "app.log.1"]
        for log in logs:
            log.write_text("keep me", encoding="utf-8")
        for mode in ("stale", "reopen"):
            self.run_lab(mode)
            for log in logs:
                self.assertEqual(log.read_text(encoding="utf-8"), "keep me")

    def test_rejects_missing_unknown_and_extra_arguments(self):
        for args in ([], ["unknown"], ["reopen", "app.log"]):
            with self.subTest(args=args):
                result = self.run_lab(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_missing_stat_is_a_lab_error_and_still_cleans_up(self):
        # Restrict the subprocess to the tools needed for setup and cleanup.
        tools = self.root / "bin"
        tools.mkdir()
        for tool in ("mktemp", "rm", "rmdir"):
            (tools / tool).symlink_to(shutil.which(tool))
        result = self.run_lab("stale", path=str(tools))
        self.assertEqual(result.returncode, 2)
        self.assertIn("stat", result.stderr)
        self.assertNotIn("REVIEW", result.stdout)
