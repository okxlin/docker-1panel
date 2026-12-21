#!/usr/bin/env python3
"""Verify bounded diagnostic capture and disclosure controls."""

import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


TOOL = Path(__file__).with_name("initialization-diagnostic.py")
spec = importlib.util.spec_from_file_location("initialization_diagnostic", TOOL)
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)


class DiagnosticContracts(unittest.TestCase):
    def test_logger_prefix_and_arguments_never_disclose_credentials(self):
        secret = "CREDENTIAL_CANARY_DO_NOT_EXPORT"
        output = diagnostic.safe_summary((
            f"[ERROR token={secret}] panic: runtime error: invalid memory address or nil pointer dereference\n"
            f"[DEBUG password={secret}] github.com/1Panel-dev/1Panel/core/app/service.(*Service).Run(0x1, {secret})\n"
            f"[TRACE api_key={secret}] /private/{secret}/core/app/service/service.go:77 +0x12\n"
        ).encode())
        serialized = json.dumps(output)
        self.assertNotIn(secret, serialized)
        self.assertEqual(output["panic_types"], [diagnostic.KNOWN_PANICS[0]])
        self.assertEqual(output["go_stack"], [
            {"function": "github.com/1Panel-dev/1Panel/core/app/service.(*Service).Run"},
            {"source": "service.go", "line": 77}])

    def test_unknown_panic_is_suppressed(self):
        secret = "SECRET_VALUE_987"
        result = diagnostic.safe_summary(f"logger password={secret} panic: {secret}\n".encode())
        self.assertEqual(result["panic_types"], ["panic message suppressed"])
        self.assertNotIn(secret, json.dumps(result))

    def test_error_categories_are_booleans_without_log_body(self):
        secret = "PRIVATE_TOKEN_123"
        result = diagnostic.safe_summary((f"token={secret} address already in use\n"
            f"password={secret} database is locked\napi_key={secret} yaml: unmarshal errors\n").encode())
        self.assertTrue(result["safe_error_categories"]["address_in_use"])
        self.assertTrue(result["safe_error_categories"]["database_busy"])
        self.assertTrue(result["safe_error_categories"]["configuration_parse"])
        self.assertNotIn(secret, json.dumps(result))

    def test_unreviewed_function_and_nonstack_paths_are_not_exported(self):
        result = diagnostic.safe_summary(b"panic: secret message\nprivate.secretFunction(secret)\n"
                                         b"password=/private/token.go:123 and secret text\n")
        self.assertEqual(result["go_stack"], [])

    def test_application_logs_limit_file_count_and_bytes_without_following_symlinks(self):
        with tempfile.TemporaryDirectory(prefix="1panel-log-diagnostic-") as directory:
            root = Path(directory)
            for i in range(20):
                (root / f"{i}.log").write_bytes(b"panic: runtime error: integer divide by zero\n")
            result = diagnostic.application_log_summaries(root, limit=3, byte_limit=100)
            self.assertEqual(result["files_examined"], 3)
            self.assertEqual(result["files_read"], 3)
            self.assertTrue(result["file_limit_reached"])
            self.assertTrue(all(row["captured_byte_count"] <= 100 for row in result["logs"]))
        with tempfile.TemporaryDirectory(prefix="1panel-log-diagnostic-") as directory:
            root = Path(directory)
            (root / "large.log").write_bytes(b"SENSITIVE" * 40)
            (root / "linked.log").symlink_to(root / "large.log")
            (root / "directory.log").mkdir()
            (root / "ignore.txt").write_text("SENSITIVE")
            result = diagnostic.application_log_summaries(root, byte_limit=100)
            self.assertEqual(result["files_read"], 0)
            self.assertEqual(result["skipped"], 3)
            self.assertNotIn("SENSITIVE", json.dumps(result))

    def test_available_small_panic_is_captured_before_inherited_pipe_reaches_eof(self):
        with tempfile.TemporaryDirectory(prefix="1panel-pipe-diagnostic-") as directory:
            marker = Path(directory) / "child.pid"
            producer = (
                "import os,subprocess,sys; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                "open(sys.argv[1],'w').write(str(child.pid)); "
                "os.write(2,b'panic: runtime error: integer divide by zero\\n'); "
                "raise SystemExit(2)"
            )
            process = subprocess.Popen([sys.executable, "-c", producer, str(marker)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            streams = {"stdout": diagnostic.channel_capture(process.stdout),
                       "stderr": diagnostic.channel_capture(process.stderr)}
            child_pid = None
            try:
                self.assertEqual(process.wait(timeout=5), 2)
                child_pid = int(marker.read_text())
                deadline = time.monotonic() + 2
                while streams["stderr"]["observed_byte_count"] == 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                result = diagnostic.diagnostic_summary({"process": process, "name": "1panel-core",
                                                         "channels": streams})
                self.assertEqual(result["panic_types"], ["runtime error: integer divide by zero"])
                self.assertLess(result["channels"]["stderr"]["observed_byte_count"], 4096)
                self.assertFalse(result["channels"]["stderr"]["eof"])
                self.assertFalse(result["observation_complete"])
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                if child_pid is None and marker.exists():
                    child_pid = int(marker.read_text())
                if child_pid is not None:
                    os.kill(child_pid, signal.SIGTERM)
                for stream in streams.values():
                    stream["thread"].join(timeout=3)

    def test_channel_capture_keeps_bounded_tail_and_reports_truncation(self):
        producer = "import os; os.write(1,b'X'*2000+b'\\npanic: runtime error: integer divide by zero\\n')"
        process = subprocess.Popen([sys.executable, "-c", producer], stdout=subprocess.PIPE)
        stream = diagnostic.channel_capture(process.stdout, limit=100)
        self.assertEqual(process.wait(timeout=5), 0)
        stream["thread"].join(timeout=3)
        result = diagnostic.channel_summary(stream)
        self.assertGreater(result["observed_byte_count"], 2000)
        self.assertEqual(result["captured_byte_count"], 100)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["eof"])
        self.assertTrue(result["reader_thread_finished"])
        self.assertFalse(result["capture_complete"])
        self.assertEqual(result["panic_types"], ["runtime error: integer divide by zero"])


if __name__ == "__main__":
    unittest.main()
