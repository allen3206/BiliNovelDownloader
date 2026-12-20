"""V02/V03/V15：只使用可丟棄的書庫與核心清單。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, mock
from uuid import uuid4
from zipfile import ZIP_DEFLATED

import publication as pub
from epub_sample import write_epub
from packer import PackerResult


class PublicationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="合成 書庫 ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.event = Event()
        self.simp = self.base / "downloads/簡體/这里"
        self.trad = self.base / "downloads/繁體/這裡"
        self.start()

    def start(self, n=1, selected=None, text="这里"):
        self.work = pub.create_work(self.base, uuid4().hex)
        self.files = [write_epub(self.work / "core/这里" / f"这里 这里 {i}.epub", text=text)
                      for i in range(1, n + 1)]
        self.r = PackerResult(True, "success", 0, self.files,
                              job_id=self.work.name, selected=selected or list(range(1, n+1)),
                              expected_outputs=n, output_stats=list(map(pub._stamp, self.files)))

    def run_job(self, progress=lambda s: None):
        job = pub.publish(self.base, self.work, "2", self.r, self.event, progress)
        self.assertEqual(sum(job.counts.values()), job.expected or 0)
        return job

    def test_deflated_mimetype_is_info_only_and_other_warnings_still_surface(self):
        from epub_sample import members, write_members
        for missing_cover in (False, True):
            with self.subTest(missing_cover=missing_cover):
                self.start(2)
                for index, path in enumerate(self.files):
                    files = members()
                    if missing_cover and index == 1:
                        files["OPS/book.opf"] = files["OPS/book.opf"].replace(
                            b"</metadata>", b'<meta name="cover" content="missing"/></metadata>')
                    if missing_cover:
                        path = self.files[index] = path.with_name("另一批 " + path.name)
                    write_members(path, files, ZIP_DEFLATED)
                self.r.output_stats = list(map(pub._stamp, self.files))
                with self.assertLogs(level="INFO") as logs:
                    job = self.run_job()
                notes = [r for r in logs.records if "Deflate" in r.getMessage()]
                self.assertEqual([r.levelname for r in notes], ["INFO", "INFO"])
                self.assertNotIn("mimetype", job.summary())
                self.assertEqual(job.counts["新增"], 2)
                if missing_cover:
                    self.assertEqual(job.title, "完成但有警告", job.summary())
                    self.assertIn("封面", job.summary())
                else:
                    self.assertEqual(job.title, "全部完成", job.summary())

    def test_only_reported_files_and_source_bytes(self):
        a = write_epub(self.simp / "1.epub")
        b = write_epub(self.trad / "2.epub")
        old = [p.read_bytes() for p in (a, b)]
        extra = write_epub(self.files[0].with_name("旁檔.epub"))
        source = self.files[0].read_bytes()
        job = self.run_job()
        self.assertEqual(job.title, "全部完成", job.summary())
        self.assertEqual(job.counts["新增"], 1)
        self.assertEqual(old, [p.read_bytes() for p in (a, b)])
        self.assertEqual((self.simp / "这里 1.epub").read_bytes(), source)
        self.assertTrue((self.trad / "這裡 1.epub").is_file())
        self.assertTrue(extra.exists())
        self.assertFalse((self.simp / extra.name).exists())

    def test_batch_contract_rejects_zero_missing_wrong_job_and_changed_file(self):
        for case in ("zero", "missing", "job", "changed", "wrong-id", "core-failure", "duplicate"):
            with self.subTest(case=case):
                self.start(0 if case == "zero" else 2)
                if case == "missing":
                    self.r.expected_outputs = 3
                elif case == "job":
                    self.r.job_id = uuid4().hex
                elif case == "changed":
                    self.files[-1].write_bytes(b"x")
                elif case == "wrong-id":
                    write_epub(self.files[-1], "3")
                    self.r.output_stats = list(map(pub._stamp, self.files))
                elif case == "core-failure":
                    self.r.success = False
                elif case == "duplicate":
                    self.files[-1] = self.files[0]
                job = self.run_job()
                self.assertEqual(job.title, "失敗")
                self.assertFalse(self.simp.exists())

    def test_three_volumes_second_conversion_fails(self):
        self.start(3)
        convert = pub.convert_epub

        def convert_one(src, *args):
            if src == self.files[1]:
                raise ValueError("格式不支援")
            return convert(src, *args)

        with mock.patch.object(pub, "convert_epub", side_effect=convert_one):
            job = self.run_job()
        self.assertEqual([p.status for p in job.pairs], ["新增", "失敗", "新增"], job.summary())
        self.assertEqual(job.title, "部分成功")
        self.assertTrue(self.files[1].exists())
        self.assertEqual(len(list(self.trad.iterdir())), 2)

    def test_conflicting_new_source_blocks_entire_batch_even_with_unknown_source(self):
        from epub_sample import members, write_members
        self.start(2)
        files = members(book_id="3")
        files["OPS/book.opf"] = files["OPS/book.opf"].replace(
            b"</metadata>", b"<dc:source>unknown</dc:source></metadata>")
        write_members(self.files[-1], files)
        self.r.output_stats = list(map(pub._stamp, self.files))
        self.assertIn("ID", self.run_job().failure)
        self.assertFalse(self.simp.exists())

    def test_source_missing_remains_together_but_never_reuses_unknown_old_directory(self):
        self.start(3)
        write_epub(self.simp / "old.epub", book_id=None)
        for path in self.files:
            write_epub(path, book_id=None)
        self.r.output_stats = list(map(pub._stamp, self.files))
        job = self.run_job()
        self.assertEqual(job.counts["新增"], 3, job.summary())
        self.assertEqual({p.targets[0].parent.name for p in job.pairs}, {"这里 (ID-2)"})

    def test_merged_once_and_repeat_is_skipped(self):
        for status in ("新增", "略過"):
            self.start(selected=[1, 2, 3])
            job = self.run_job()
            self.assertEqual(job.counts[status], 1, job.summary())
        self.assertEqual(job.title, "無須更新")
        self.assertFalse((self.work / "stage/1.epub").exists())
        self.assertEqual(job.retained_bytes, self.files[0].stat().st_size)

    def test_io_error_never_replaces_old(self):
        old = write_epub(self.trad / "這裡 1.epub", text="舊版")
        data = old.read_bytes()
        for exc in (OSError("disk full"), PermissionError(), OSError("lock")):
            self.start(2)
            with mock.patch.object(pub, "convert_epub", side_effect=exc):
                job = self.run_job()
            self.assertEqual(job.counts["失敗"], 1)
            self.assertEqual(job.counts["未處理"], 1)
            self.assertEqual(old.read_bytes(), data)
            self.assertTrue(all(p.exists() for p in self.files))

    def test_existing_pair_changes_after_skip_decision(self):
        first = self.run_job()
        old = first.pairs[0].targets[1]
        self.start()
        job = self.run_job(lambda s: old.write_bytes(b"external") if s.startswith("入庫") else None)
        self.assertEqual(job.title, "失敗", job.summary())
        self.assertEqual(job.counts["略過"], 0)
        self.assertEqual(old.read_bytes(), b"external")
        self.assertTrue(self.files[0].exists())

    def test_late_cancel_does_not_hide_completed_commit(self):
        move = pub._move_new

        def race(src, dst):
            move(src, dst)
            if dst.parent == self.simp:
                self.event.set()

        with mock.patch.object(pub, "_move_new", side_effect=race):
            job = self.run_job()
        self.assertTrue(job.late_cancel)
        self.assertFalse(job.cancelled)
        self.assertIn("取消未生效", job.summary())
        self.assertEqual(job.counts["新增"], 1)

    def test_first_destination_taken_no_overwrite_or_unmarked_retry(self):
        move = pub._move_new

        def race(src, dst):
            if dst.parent == self.simp:
                dst.write_bytes(b"first")
            move(src, dst)

        with mock.patch.object(pub, "_move_new", side_effect=race):
            job = self.run_job()
        self.assertEqual(job.title, "待核對")
        self.assertEqual(job.pairs[0].targets[0].read_bytes(), b"first")
        self.assertFalse(job.pairs[0].targets[1].exists())
        self.assertTrue(self.files[0].exists())
        self.assertTrue((self.work / pub.MARKER).exists())

    def test_rename_retries_only_sharing_violations_with_bound(self):
        locked = PermissionError()
        locked.winerror = 32
        with mock.patch.object(pub.os, "name", "nt"), mock.patch.object(
                pub.os, "rename", side_effect=[locked, locked, None]) as rename:
            pub._move_new("src", "dst")
            self.assertEqual(rename.call_count, 3)
        with mock.patch.object(pub.os, "name", "nt"), mock.patch.object(
                pub.os, "rename", side_effect=PermissionError()) as rename:
            with self.assertRaises(PermissionError):
                pub._move_new("src", "dst")
            rename.assert_called_once()

    def test_cancel_before_commit(self):
        job = self.run_job(lambda s: self.event.set() if s.startswith("入庫") else None)
        self.assertEqual(job.title, "已取消", job.summary())
        self.assertTrue(self.files[0].exists())
        self.assertEqual(list(self.simp.glob("*.epub")), [])

    def test_cancel_inside_pair_finishes_both_then_stops(self):
        self.start(2)
        move = pub._move_new

        def race(src, dst):
            move(src, dst)
            if dst.parent == self.simp:
                self.event.set()

        with mock.patch.object(pub, "_move_new", side_effect=race):
            job = self.run_job()
        self.assertEqual(job.title, "已取消", job.summary())
        self.assertEqual(job.counts["新增"], 1)
        self.assertEqual(job.counts["未處理"], 1)
        self.assertTrue(all(p.exists() for p in job.pairs[0].targets))

    def test_one_side_or_different_hash_uses_common_suffix(self):
        original = write_epub(self.trad / "這裡 1.epub", text="先到")
        data = original.read_bytes()
        for n in [2, 3]:
            self.start(text=str(n))
            job = self.run_job()
            self.assertEqual(job.title, "完成但有警告", job.summary())
            self.assertTrue(all(p.name.endswith(f" ({n}).epub") for p in job.pairs[0].targets))
            self.assertEqual(original.read_bytes(), data)

    def test_existing_later_pair_before_filling_gap(self):
        first = self.run_job().pairs[0]
        later = tuple(p.with_name(p.stem + " (3).epub") for p in first.targets)
        for p, dst in zip(first.targets, later):
            p.rename(dst)
        self.start()
        job = self.run_job()
        self.assertEqual(job.title, "無須更新", job.summary())
        self.assertEqual(job.pairs[0].targets, later)
        self.assertFalse(any(p.exists() for p in first.targets))

    def test_foreign_book_arrives_just_before_commit(self):
        def change(stage):
            if stage.startswith("入庫"):
                write_epub(self.trad / "external.epub", book_id="3")
        job = self.run_job(change)
        self.assertEqual(job.title, "失敗")
        self.assertTrue(self.files[0].is_file())
        self.assertFalse(any(p.exists() for p in job.pairs[0].targets))

    def test_full_result_requires_complete_unique_selection(self):
        self.start(2, selected=[1, 1])
        self.assertIn("清單", self.run_job().failure)
        job = pub.JobResult(self.work, 2, [pub.Pair(self.files[0], "新增")])
        self.assertEqual(job.title, "部分成功")
        self.assertEqual(job.counts["未處理"], 1)

    def test_marker_changed_during_recovery_is_preserved(self):
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=PermissionError):
            self.assertEqual(self.run_job().title, "待核對")
        marker = self.work / pub.MARKER
        matches = pub._matches

        def replace_record(*args):
            marker.write_text("new record")
            return matches(*args)

        with mock.patch.object(pub, "_matches", side_effect=replace_record):
            self.assertTrue(pub.recover(self.base)[1])
        self.assertEqual(marker.read_text(), "new record")

    def test_mixed_book_ids_and_unknown_old_ownership(self):
        write_epub(self.simp / "1.epub")
        write_epub(self.simp / "2.epub", book_id="3")
        write_epub(self.trad.with_name("這裡 (ID-2)") / "3.epub", book_id=None)
        job = self.run_job()
        self.assertEqual(job.counts["新增"], 1, job.summary())
        self.assertTrue(all(p.parent.name.endswith(" (ID-2) (2)") for p in job.pairs[0].targets))

    def test_external_race_second_file_preserved_restart_twice(self):
        move = pub._move_new
        self.start(2)

        def race(src, dst):
            if dst.parent == self.trad:
                dst.write_bytes(b"external")
            move(src, dst)

        with mock.patch.object(pub, "_move_new", side_effect=race):
            job = self.run_job()
        self.assertEqual(job.title, "待核對", job.summary())
        self.assertEqual(job.counts["新增"], 0)
        self.assertEqual(job.counts["未處理"], 1)
        first, second = job.pairs[0].targets
        self.assertTrue(first.is_file())
        self.assertTrue((self.work / "stage/1.epub").is_file())
        for _ in range(2):
            self.assertTrue(pub.recover(self.base)[1])
            self.start()
            self.assertEqual(self.run_job().counts["新增"], 0)
            self.assertEqual(second.read_bytes(), b"external")

    def test_marker_cleanup_failure_never_double_counts(self):
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=PermissionError):
            job = self.run_job()
        self.assertEqual(job.counts["待核對"], 1, job.summary())
        self.assertEqual(pub.recover(self.base), ([self.work], []))
        self.assertEqual(pub.recover(self.base), ([], []))
        self.assertEqual(len(list(self.simp.iterdir())), 1)

    def test_bad_marker_preserved_blocks_new_commit(self):
        marker = self.work / pub.MARKER
        marker.write_text("[]")
        self.assertEqual(self.run_job().counts["新增"], 0)
        self.assertEqual(marker.read_text(), "[]")

    def test_marker_write_fails_before_first_move(self):
        with mock.patch.object(pub.os, "fsync", side_effect=OSError("disk full")):
            job = self.run_job()
        self.assertEqual(job.title, "失敗")
        self.assertTrue(self.files[0].is_file())
        self.assertFalse(list(self.simp.glob("*.epub")))
