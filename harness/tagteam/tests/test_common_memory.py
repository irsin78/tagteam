"""Test the machine-local memory store using isolated temporary homes."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common_memory as memory
from models_collect import machine_lock


class CommonMemoryTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.path = self.home / "memory.md"
        env = patch.dict(os.environ, {"TAGTEAM_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def cmd(self, *args, raw=b""):
        stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            code = memory.main(args)
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def save(self, raw, revision="missing"):
        code, result, err = self.cmd("replace", "--if-revision", revision, raw=raw)
        self.assertEqual((code, err), (0, ""))
        return result["revision"]

    def test_absence_and_revision_checked_clear(self):
        self.assertEqual(memory.read_memory(), "")
        self.assertEqual(self.cmd("show")[1], {"revision": "missing", "text": ""})
        self.assertFalse(self.home.exists())
        rev = self.save(b"Keep review independent.\n")
        self.assertEqual(memory.read_memory(), "Keep review independent.\n")
        self.assertEqual(self.cmd("clear", "--if-revision", "missing")[0], 1)
        self.assertTrue(self.path.exists())
        self.assertEqual(self.cmd("clear", "--if-revision", rev)[1], {"revision": "missing"})
        self.assertFalse(self.path.exists())

    def test_byte_limit_and_utf8_are_exact(self):
        rules = "\uaddc" * 682 + "\r\n"
        raw = rules.encode("utf-8")
        self.assertEqual(len(raw), 2048)
        rev = self.save(raw)
        self.assertEqual(self.cmd("show")[1], {"revision": rev, "text": rules})
        self.assertEqual(self.path.read_bytes(), raw)
        for invalid in (raw + b"x", b"\xff"):
            with self.subTest(length=len(invalid)):
                code, _, err = self.cmd("replace", "--if-revision", rev, raw=invalid)
                self.assertEqual(code, 1)
                self.assertIn("UTF-8", err)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_launcher_workers_cannot_replace_or_clear(self):
        rev = self.save(b"Existing rule.\n")
        with patch.dict(os.environ, {"HARNESS_DELEGATE_RUN": "1"}):
            for cmd, raw in (("replace", b"Worker rule.\n"), ("clear", b"")):
                with self.subTest(cmd=cmd):
                    code, _, err = self.cmd(cmd, "--if-revision", rev, raw=raw)
                    self.assertEqual(code, 1)
                    self.assertIn("worker runs cannot change common memory", err)
        self.assertEqual(self.path.read_bytes(), b"Existing rule.\n")

    def test_draft_file_and_stale_writes(self):
        rev = self.save(b"First\n")
        draft = self.root / "edited.md"
        draft.write_bytes(b"Second\n")
        code, result, err = self.cmd("replace", "--if-revision", rev, "--file", str(draft))
        self.assertEqual((code, err), (0, ""))
        self.assertNotEqual(result["revision"], rev)
        code, _, err = self.cmd("replace", "--if-revision", rev, raw=b"Stale\n")
        self.assertEqual(code, 1)
        self.assertIn("revision changed", err)
        self.assertEqual(memory.read_memory(), "Second\n")

    def test_corrupt_or_oversize_memory_is_reported_and_preserved(self):
        self.home.mkdir()
        for raw in (b"\xff", b"x" * 2049):
            with self.subTest(length=len(raw)):
                self.path.write_bytes(raw)
                with self.assertRaises(memory.MemoryStoreError):
                    memory.read_memory()
                code, _, err = self.cmd("show")
                self.assertEqual(code, 1)
                self.assertIn("memory.md", err)
                self.assertEqual(self.cmd("replace", "--if-revision", "missing", raw=b"New")[0], 1)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_atomic_failure_preserves_previous_and_removes_temp(self):
        rev = self.save(b"Previous\n")
        with patch.object(memory.os, "replace", side_effect=PermissionError("denied")):
            code, _, err = self.cmd("replace", "--if-revision", rev, raw=b"New\n")
        self.assertEqual(code, 1)
        self.assertIn("denied", err)
        self.assertEqual(self.path.read_bytes(), b"Previous\n")
        self.assertEqual(list(self.home.glob(".memory-*.tmp")), [])

    def test_readers_see_complete_data_and_writers_respect_lock(self):
        rev = self.save(b"Some rules")
        with machine_lock(self.home, "memory.lock", wait=0) as held:
            self.assertTrue(held)
            self.assertEqual(memory.read_memory(), "Some rules")
            with patch("models_collect.LOCK_POLL_SECONDS", 0.01):
                code, _, err = self.cmd("clear", "--if-revision", rev)
            self.assertEqual(code, 1)
            self.assertIn("could not lock", err)
        self.assertEqual(memory.read_memory(), "Some rules")

    def test_separate_project_directories_use_same_home(self):
        self.save(b"Use a narrow brief.")
        other = self.root / "project"
        other.mkdir()
        previous = Path.cwd()
        try:
            os.chdir(other)
            self.assertEqual(memory.read_memory(), "Use a narrow brief.")
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    unittest.main()
