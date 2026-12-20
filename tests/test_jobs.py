"""V05/V09：真實 Tk 排程與合成管線；不接觸內容站或正式書庫。"""
import gc
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import gui
import jobs
from core import parse_book
from packer import PackerResult
from publication import JobResult, Pair
from scraper import NovelInfo


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="獨立 工作 ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.scraper = Mock()
        self.book = parse_book("2")
        self.scraper.fetch_info.return_value = NovelInfo(self.book.url, title="書名")
        self.scraper.fetch_catalog.return_value = [("1", "第一卷"), ("2", "第二卷")]
        self.post = Mock()

    def test_fake_process_to_verified_pair(self):
        fixture = Path(__file__).parent / "fixtures/fake_packer.py"
        popen = subprocess.Popen

        def spawn(cmd, **kw):
            return popen([sys.executable, "-B", "-u", str(fixture.resolve()), "--scenario", "single",
                          "--fragment-prompts"], **kw)

        shared = self.base / "temp/其他工作"
        shared.mkdir(parents=True)
        (shared / "a").write_text("keep")
        job = jobs.Job(Mock(id="2", url="https://fixture.invalid/2"), download=True)
        with patch.object(jobs, "find_downloader_exe", return_value=Path("fake.exe")), \
             patch("packer.subprocess.Popen", side_effect=spawn) as runner:
            result = jobs.run_job(job, self.base, self.scraper, self.post)
        runner.assert_called_once()
        self.assertEqual(result.counts["新增"], 1, result.summary())
        self.assertTrue(all(p.is_file() for p in result.pairs[0].targets))
        self.assertEqual(result.work, self.base / ".bnd-work" / job.id)
        self.assertFalse((result.work / "core/packer.pid").exists())
        self.assertEqual((shared / "a").read_text(), "keep")
        progress = [c.args[1] for c in self.post.call_args_list if c.args[0] == "progress"]
        self.assertFalse(any("100%" in s for s in progress))
        self.assertTrue(any("繁化" in s for s in progress))

    def test_auto_query_uses_snapshot_and_never_publishes_partial(self):
        job = jobs.Job(self.book, download=True, volumes="1,2", title="2")
        bad = PackerResult(False, "error", message="缺卷", phase="packing", expected_outputs=2)
        with patch.object(jobs, "find_downloader_exe", return_value=Path("fake.exe")), \
             patch.object(jobs, "run_interactive_packer", return_value=bad) as run, \
             patch.object(jobs, "publish") as publish:
            result = jobs.run_job(job, self.base, self.scraper, self.post)
        publish.assert_not_called()
        self.assertEqual(run.call_args.kwargs["preview_titles"], ("第一卷", "第二卷"))
        self.assertEqual(run.call_args.args[4], "2")
        self.assertEqual(result.counts["未處理"], 2)
        self.assertIn("缺卷", result.summary())
        self.assertIn("核心未完整交付", result.summary())

    def test_catalog_identity_conflict_blocks_auto_download(self):
        self.scraper.fetch_catalog.side_effect = jobs.BookMismatch("書籍 ID 不符")
        with patch.object(jobs, "run_interactive_packer") as runner:
            result = jobs.run_job(jobs.Job(self.book, download=True), self.base, self.scraper, self.post)
        runner.assert_not_called()
        self.assertIn("書籍 ID", result.failure)

    def test_preview_cancel_prevents_catalog_and_core(self):
        job = jobs.Job(self.book, download=True)
        self.scraper.fetch_info.side_effect = lambda *a, **k: job.cancel.set()
        with patch.object(jobs, "find_downloader_exe") as select:
            result = jobs.run_job(job, self.base, self.scraper, self.post)
        self.assertEqual(result.title, "已取消")
        select.assert_not_called()
        self.scraper.fetch_catalog.assert_not_called()

    def test_cancel_while_verifying_kernel_never_starts_process(self):
        job = jobs.Job(self.book, download=True, query=False)
        with patch.object(jobs, "find_downloader_exe", side_effect=lambda *a, **k: job.cancel.set()), \
             patch.object(jobs, "run_interactive_packer") as runner:
            result = jobs.run_job(job, self.base, self.scraper, self.post)
        runner.assert_not_called()
        self.assertTrue(result.cancelled)

    def test_snapshot_change_at_launch_blocks_even_remembered_core(self):
        choice = jobs.KernelChoice(self.base / "old.exe", "a" * 64, "1.2.3", "manual")
        changed = jobs.KernelChoice(choice.path, "b" * 64, choice.version, choice.status)
        job = jobs.Job(self.book, download=True, query=False, kernel=choice)
        with patch("kernels.inspect_kernel", return_value=changed), \
             patch.object(jobs, "run_interactive_packer") as runner:
            result = jobs.run_job(job, self.base, self.scraper, self.post)
        self.assertIn("設定變更", result.summary())
        runner.assert_not_called()

    def test_legacy_pid_blocks_without_killing(self):
        temp = self.base / "temp"
        temp.mkdir()
        marker = temp / "packer.pid"
        marker.write_text("123")
        with patch.object(jobs, "run_interactive_packer") as runner:
            result = jobs.run_job(jobs.Job(self.book, True, False), self.base, self.scraper, self.post)
        runner.assert_not_called()
        self.assertIn("核對", result.summary())
        self.assertEqual(marker.read_text(), "123")

    def test_specific_diagnostics_keep_original_phase(self):
        for text, hint in [("DioExceptionType.connectionTimeout", "連線逾時"),
                           ("DioExceptionType.receiveTimeout", "接收逾時"),
                           ("HTTP 429", "限流"), ("HTTP 403", "拒絕"),
                           ("Failed host lookup", "DNS"), ("章节解析失败", "章節解析失敗")]:
            result = PackerResult(False, "error", phase="packing", message=text)
            msg = jobs._diagnosis(self.base, result)
            self.assertIn(hint, msg)
            self.assertIn(text, msg)
            self.assertIn("核心打包", msg)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for p in [patch.object(gui, "get_base_path", return_value=self.base),
                  patch.object(gui, "inspect_kernel", return_value=Mock(is_default=True)),
                  patch.object(gui.Application, "setup_logging", lambda self: None),
                  patch.object(gui.Application, "_start_update_check", lambda self: None)]:
            p.start()
            self.addCleanup(p.stop)
        self.app = gui.Application()
        self.app.withdraw()
        self.app.url_var.set("2")
        self.app._show_result = Mock()
        self.gate = threading.Event()
        self.addCleanup(self.release)

    def release(self):
        self.gate.set()
        if self.app.worker:
            self.app.worker.join(3)
        self.app.destroy()
        self.app = None

    def pump(self):
        until = time.monotonic() + 4
        while self.app.job and time.monotonic() < until:
            self.app.update()
            time.sleep(.01)
        self.assertIsNone(self.app.job)

    def hold(self, job, base, scraper, post):
        post("download", None)
        self.gate.wait(3)
        return JobResult(base, None, cancelled=job.cancel.is_set(), failure="test")

    def test_manual_kernel_dialog_cancel_and_remember(self):
        app = self.app
        app.attributes("-alpha", 0)
        app.deiconify()
        app.update()
        choice = jobs.KernelChoice(self.base / "test.exe", "a" * 64, "1.2.3", "manual")

        def respond(win):
            widgets = win.winfo_children()[0].winfo_children()
            check = next(w for w in widgets if isinstance(w, gui.ttk.Checkbutton))
            self.assertFalse(check.instate(["selected"]))
            self.assertTrue(app.confirming)
            self.assertEqual(next(w.get() for w in widgets if isinstance(w, gui.ttk.Entry)), choice.sha256)
            if action == "繼續使用":
                check.invoke()
            next(w for w in widgets if isinstance(w, gui.ttk.Button) and w.cget("text") == action).invoke()

        with patch.object(gui, "inspect_kernel", return_value=choice), \
             patch.object(app, "wait_window", side_effect=respond), patch.object(gui, "run_job") as run:
            action = "取消"
            app.start_process()
            run.assert_not_called()
            self.assertIsNone(app.job)
            self.assertFalse(app.confirming)
            action = "繼續使用"
            self.assertEqual(app._choose_kernel(), choice)
            self.assertTrue(gui.trusts_kernel(self.base, choice.sha256))
            with patch.object(gui.messagebox, "showinfo"):
                app._clear_kernel_trust()
            self.assertFalse(gui.trusts_kernel(self.base, choice.sha256))

    def test_double_click_history_and_stale_callbacks(self):
        app = self.app
        with patch.object(gui, "run_job", side_effect=self.hold) as call:
            app.start_process()
            old = app.job
            self.assertEqual(app.app_state, gui.AppState.CHECKING)
            app.start_process()
            app.check_novel_info()
            app._fill_url_from_history("3")
            self.assertIs(app.job, old)
            self.assertEqual(app.url_var.get(), old.book.url)
            self.gate.set()
            self.pump()
            call.assert_called_once()
            app._show_result.assert_called_once()
            self.gate.clear()
            app.start_process()
            current = app.job
            self.assertNotEqual(current.id, old.id)
            self.assertIsNot(current.cancel, old.cancel)
            for kind in ("progress", "catalog", "info", "preview", "end"):
                app._dispatch(old.id, kind, "不應更新")
            self.assertIs(app.job, current)
            self.assertNotEqual(app.stage, "不應更新")

    def test_direct_download_skips_query_and_old_mapping(self):
        app = self.app
        app.last_checked_url = parse_book("3").url
        app.preview_titles = ("舊書",)
        app.vol_mode_var.set("specific")
        app.vol_specific_var.set("2")
        app.scraper = Mock()
        with patch.object(gui.messagebox, "askyesno", return_value=True), \
             patch("jobs.find_downloader_exe", return_value=Path("fake.exe")), \
             patch("jobs.run_interactive_packer", return_value=PackerResult(False, "cancelled")) as run:
            app.start_process()
            self.pump()
        app.scraper.fetch_info.assert_not_called()
        run.assert_called_once()
        self.assertIsNone(run.call_args.kwargs["preview_titles"])
        self.assertEqual(run.call_args.args[2], "2")
        self.assertIsNone(app.preview_titles)

    def test_close_refuse_then_accept_waits_for_worker(self):
        app = self.app
        with patch.object(gui, "run_job", side_effect=self.hold), \
             patch.object(gui.messagebox, "askyesno", side_effect=[False, True]) as ask, \
             patch.object(app, "destroy") as destroy:
            app.start_process()
            app.on_closing()
            self.assertFalse(app.job.cancel.is_set())
            self.assertFalse(app.closing)
            app.on_closing()
            app.on_closing()
            self.assertTrue(app.job.cancel.is_set())
            self.assertEqual(ask.call_count, 2)
            app.close_since -= 9
            time.sleep(.06)
            app.update()
            self.assertIn("尚未完成收尾", app.progress_var.get())
            destroy.assert_not_called()
            self.gate.set()
            self.pump()
            destroy.assert_called_once()

    def test_local_and_upstream_verification_colors_are_independent(self):
        app = self.app
        app.attributes("-alpha", 0)
        app.deiconify()
        app.update()
        app._build_update_window()
        try:
            result = dict(repo=gui.PACKER_REPO, local="0.2.50", local_status="baseline",
                          latest="v0.3.0-alpha", status="unknown", prerelease=True,
                          detail="基準版，雜湊相符")
            app._apply_update_results({"packer": result})
            labels = app._upd_labels["packer"]
            self.assertEqual(str(labels["local"].cget("foreground")), gui._VERIFIED)
            self.assertIn("雜湊相符", labels["local"].cget("text"))
            self.assertEqual(str(labels["latest"].cget("foreground")), gui._UNVERIFIED)
            self.assertNotIn("雜湊", labels["latest"].cget("text"))
            self.assertIn("其他版本", labels["latest"].cget("text"))
            result.update(local_status="manual", detail="未驗證（已記住）",
                          status="update", recommended="v0.3.0-alpha")
            app._apply_update_results({"packer": result})
            self.assertEqual(str(labels["local"].cget("foreground")), gui._UNVERIFIED)
            self.assertEqual(str(labels["latest"].cget("foreground")), gui._VERIFIED)
            app._update_checking = True
            app._refresh_update_window()
            self.assertEqual(str(labels["latest"].cget("foreground")), gui._MUTED)
            self.assertNotIn("已記住", labels["local"].cget("text"))
        finally:
            app._update_win.destroy()

    def test_stale_update_menu_removed(self):
        self.app._apply_update_results({"app": {"status": "update"}})
        self.assertTrue(self.app._update_menu_added)
        self.app._apply_update_results({"app": {"status": "network"}})
        self.assertFalse(self.app._update_menu_added)
        self.assertEqual(self.app.menubar.entrycget("end", "label"), "說明")

    def test_bad_link_is_not_opened(self):
        with patch.object(gui.webbrowser, "open") as opener, patch.object(gui.messagebox, "showwarning"):
            self.app.url_var.set("file:///unsafe")
            self.app.open_url()
            opener.assert_not_called()
            self.app.url_var.set("2")
            self.app.open_url()
            opener.assert_called_once_with(parse_book("2").url)

    def test_pending_pair_during_close_is_always_shown(self):
        app = self.app
        app.job = jobs.Job(parse_book("2"), download=True)
        app.started = time.monotonic()
        app.closing = True
        app.job.cancel.set()
        result = JobResult(self.base, 1, [Pair(self.base / "test.epub", "待核對")])
        with patch.object(app, "destroy") as destroy:
            app._finish(result)
            destroy.assert_not_called()
        app._show_result.assert_called_once_with(result)
        self.assertFalse(app.closing)

    def test_late_release_holds_job_right_until_exit(self):
        app = self.app
        app.job = jobs.Job(parse_book("2"), download=True)
        app.started = time.monotonic()
        done = threading.Event()
        result = JobResult(self.base, None, cleanup_failed=True, released=done.is_set)
        app._finish(result)
        self.assertTrue(app._busy())
        app.start_process()
        self.assertIsNone(app.worker)
        done.set()
        time.sleep(.06)
        app.update()
        self.assertFalse(app._busy())
        self.assertIn("程序已退出", app.progress_var.get())

    def test_update_failure_releases_checking(self):
        with patch.object(gui, "check_updates", side_effect=RuntimeError("fixture")):
            self.app._update_checking = True
            self.app._thread_check_updates()
            self.app._dispatch(*self.app.events.get_nowait())
            self.assertFalse(self.app._update_checking)
            self.assertEqual(self.app._update_results["packer"]["status"], "network")
