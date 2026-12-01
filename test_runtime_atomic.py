"""Atomic state writes retain complete data through brief Windows sharing conflicts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xmu_runtime import atomic_json


class AtomicTests(unittest.TestCase):
    def test_sharing_conflict_retries_then_replaces(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            target.write_text('{"old": true}')
            replace = os.replace
            calls = []
            def transient(source, dest):
                calls.append(1)
                self.assertEqual({"old": True}, json.loads(target.read_text()))
                if len(calls) < 3:
                    raise PermissionError("test")
                replace(source, dest)
            with patch("xmu_runtime.os.replace", side_effect=transient), patch("xmu_runtime.time.sleep") as sleep:
                atomic_json(target, {"new": True})
            self.assertEqual({"new": True}, json.loads(target.read_text()))
            self.assertEqual(2, sleep.call_count)
            self.assertFalse(target.with_suffix(".json.tmp").exists())

    def test_exhausted_permission_retry_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            target.write_text("previous")
            with patch("xmu_runtime.os.replace", side_effect=PermissionError("test")) as replace, \
                    patch("xmu_runtime.time.sleep"):
                with self.assertRaises(PermissionError):
                    atomic_json(target, {"new": True})
            self.assertEqual("previous", target.read_text())
            self.assertEqual(6, replace.call_count)
            self.assertFalse(target.with_suffix(".json.tmp").exists())

    def test_nonpermission_errors_do_not_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            with patch("xmu_runtime.os.replace", side_effect=OSError("test")) as replace, \
                    patch("xmu_runtime.time.sleep") as sleep:
                with self.assertRaises(OSError):
                    atomic_json(target, {})
            replace.assert_called_once()
            sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
