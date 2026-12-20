"""Issue #2 的成品完整性與啟動前失敗處理測試。"""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

import packer
from epub_sample import members


class PackerValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='issue2-validation-')
        self.addCleanup(temporary.cleanup)
        # 與 run_interactive_packer 一樣展開 Windows runner 的 8.3 短路徑。
        self.work = Path(temporary.name).resolve()
        self.path = self.work / 'book.epub'
        self.members = members(text="unique-fixture-text")

    def write_archive(self):
        with zipfile.ZipFile(self.path, 'w', compression=zipfile.ZIP_STORED) as archive:
            for name, data in self.members.items():
                archive.writestr(name, data)

    def test_valid_closed_archive_passes(self):
        self.write_archive()
        packer._validate_epub(self.path)

    def test_missing_and_empty_file_are_rejected(self):
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)
        self.path.touch()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_wrong_mimetype_is_rejected(self):
        self.members['mimetype'] = b'application/zip'
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_container_without_rootfile_is_rejected(self):
        self.members['META-INF/container.xml'] = b'<container><rootfiles/></container>'
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_missing_opf_member_is_rejected(self):
        del self.members['OPS/book.opf']
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_missing_spine_file_is_rejected(self):
        del self.members['OPS/章/这里.xhtml']
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_wrong_opf_root_is_rejected(self):
        self.members['OPS/book.opf'] = b'<not-a-package/>'
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_missing_spine_is_rejected(self):
        self.members['OPS/book.opf'] = b'<package><manifest><item id="chapter" href="chapter.xhtml"/></manifest></package>'
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_unresolved_spine_reference_is_rejected(self):
        self.members['OPS/book.opf'] = self.members['OPS/book.opf'].replace(b'idref="chapter"', b'idref="missing"')
        self.write_archive()
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_corrupted_member_crc_is_rejected(self):
        self.write_archive()
        raw = self.path.read_bytes()
        self.assertEqual(raw.count(b'unique-fixture-text'), 1)
        self.path.write_bytes(raw.replace(b'unique-fixture-text', b'broken-fixture-text'))
        with self.assertRaises(ValueError):
            packer._validate_epub(self.path)

    def test_cancelled_before_start_does_not_spawn_child(self):
        cancel = threading.Event()
        cancel.set()
        with patch.object(packer.subprocess, 'Popen') as spawn:
            result = packer.run_interactive_packer(self.work/'core.exe', 'https://fixture.invalid/book',
                                                  '1', '2', '1', self.work, cancel)
        spawn.assert_not_called()
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'cancelled')
        self.assertFalse((self.work/'packer.pid').exists())

    def test_spawn_failure_is_reported_without_pid(self):
        with patch.object(packer.subprocess, 'Popen', side_effect=FileNotFoundError('missing core')):
            result = packer.run_interactive_packer(self.work/'core.exe', 'https://fixture.invalid/book',
                                                  '1', '2', '1', self.work, threading.Event())
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'error')
        self.assertIsNone(result.returncode)
        self.assertIn('missing core', result.message)
        self.assertFalse((self.work/'packer.pid').exists())

    def test_cleanup_timeout_preserves_pid_and_reports_pending_child(self):
        cancel = threading.Event()
        path = self.work / "packer.pid"
        with patch.object(packer.subprocess, "Popen") as spawn, \
                patch.object(packer.psutil, "Process") as ps, \
                patch.object(packer.os, "read", return_value=b""):
            ps.return_value.create_time.return_value = 123.0
            ps.return_value.exe.return_value = str(self.work / "core.exe")
            child = spawn.return_value
            child.pid = 23
            child.poll.return_value = None
            child.wait.side_effect = packer.subprocess.TimeoutExpired("core.exe", 5)
            result = packer.run_interactive_packer(self.work / "core.exe", "https://fixture.invalid/book",
                                                   "1", "2", "1", self.work, cancel,
                                                   job_id="test", on_process=lambda proc: cancel.set())
        self.assertFalse(result.success)
        self.assertEqual((result.reason, result.phase), ("cleanup", "cleanup"))
        self.assertEqual(json.loads(path.read_bytes())["job_id"], "test")
        self.assertIsNone(result.returncode)
        self.assertFalse(result.released())
        child.poll.return_value = 1
        self.assertTrue(result.released())

    def test_unconfirmed_pids_are_preserved_and_never_killed(self):
        exe = self.work / "fixture.exe"
        path = self.work / "packer.pid"
        record = json.dumps({"job_id": "job", "pid": 123, "exe": str(exe), "created": 12.0})
        for raw, job_id, started, error in (
                ("123", "job", 12.0, None), ("{", "job", 12.0, None),
                (record, "other", 12.0, None), (record, "job", 15.0, None),
                (record, "job", 12.0, None), (record, "job", 12.0, packer.psutil.AccessDenied(123))):
            with self.subTest(raw=raw, job_id=job_id, started=started, error=error), \
                    patch.object(packer.psutil, "Process", side_effect=error) as process:
                path.write_text(raw, encoding="utf-8")
                process.return_value.create_time.return_value = started
                process.return_value.exe.return_value = str(exe)
                self.assertTrue(packer.inspect_packer_pid(self.work, exe, job_id))
                self.assertEqual(path.read_text(encoding="utf-8"), raw)
                process.return_value.kill.assert_not_called()
                process.return_value.terminate.assert_not_called()

    def test_only_confirmed_exited_job_pid_is_cleared(self):
        exe = self.work / "fixture.exe"
        path = self.work / "packer.pid"
        path.write_text(json.dumps({"job_id": "job", "pid": 123, "exe": str(exe), "created": 12.0}))
        with patch.object(packer.psutil, "Process", side_effect=packer.psutil.NoSuchProcess(123)):
            self.assertEqual(packer.inspect_packer_pid(self.work, exe, "job"), "")
            self.assertFalse(path.exists())
            self.assertEqual(packer.inspect_packer_pid(self.work, exe, "job"), "")


if __name__ == '__main__':
    unittest.main()
