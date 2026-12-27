"""Pure stdlib tests for explicitly authorized host diagnostics (no real host calls)."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "open_webui" / "cove"))
import host_diagnostics as diag


class HostDiagnosticsTests(unittest.TestCase):
    def test_explicit_trigger(self):
        self.assertTrue(diag.requested("/macnas inspect resources"))
        self.assertTrue(diag.requested("/macnas\ninspect resources"))
        for text in ("", "/macnas2", "Use /macnas", "/MACNAS", "x\n/macnas"):
            self.assertFalse(diag.requested(text))

    def test_disabled_does_not_execute(self):
        with patch.object(diag, "enabled", return_value=False), patch.object(diag.subprocess, "run") as run:
            self.assertEqual(diag.collect()["status"], "unavailable")
            run.assert_not_called()

    def test_root_refused(self):
        with patch.object(diag, "enabled", return_value=True), patch.object(diag.os, "geteuid", return_value=0, create=True), patch.object(diag.subprocess, "run") as run:
            self.assertEqual(diag.collect()["status"], "unavailable")
            run.assert_not_called()

    def test_fixed_commands_and_clean_environment(self):
        with patch.object(diag, "enabled", return_value=True), patch.object(diag.os, "geteuid", return_value=960, create=True), patch.object(diag.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"reading")) as run:
            result = diag.collect()
            self.assertEqual(result["status"], "reported")
            self.assertEqual(set(result["commands"]), set(diag.COMMANDS))
            self.assertEqual([c.args[0] for c in run.call_args_list], [argv for group in diag.COMMANDS.values() for argv in group])
            for c in run.call_args_list:
                self.assertFalse(c.kwargs["shell"])
                self.assertEqual(c.kwargs["env"], diag.SAFE_ENV)
                self.assertEqual(c.kwargs["timeout"], 4)

    def test_failure_and_truncation(self):
        with patch.object(diag.subprocess, "run", side_effect=subprocess.TimeoutExpired("unused", 4)):
            self.assertEqual(diag._capture(("/usr/bin/free",))["status"], "unavailable")
        with patch.object(diag.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"x" * (diag.MAX_OUTPUT + 1))):
            result = diag._capture(("/usr/bin/free",))
            self.assertEqual(result["status"], "unavailable")
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["output"]), diag.MAX_OUTPUT)


if __name__ == "__main__":
    unittest.main()
