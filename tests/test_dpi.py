"""以不同 Tk 字級縮放和工作區驗證排版；不改動 Windows 顯示設定。"""
import gc
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image

import gui
from scraper import NovelInfo


class LayoutTests(unittest.TestCase):
    def test_cover_reflows_and_cancels_pending_redraw(self):
        def area(root):
            root.attributes("-alpha", 0)
            root.tk.call("tk", "scaling", 96 / 72)
            # 工作區和 Tk 的視窗上限須一起模擬，避免受 runner 實體桌面限制。
            root.maxsize(1920, 1080)
            return 0, 0, 1920, 1080

        self.addCleanup(gc.collect)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(gui, "get_base_path", return_value=Path(tmp)), \
             patch.object(gui, "_work_area", side_effect=area), \
             patch.object(gui.Application, "setup_logging"), \
             patch.object(gui.Application, "_start_update_check"):
            app = gui.Application()
            try:
                app.update()
                self.assertEqual((app.winfo_width(), app.winfo_height()), (app.px(1024), app.px(768)))
                image = Image.new("RGB", (400, 588))
                app._apply_cover_to_ui(image)
                original = app.cover_label.image.height()
                for w, h, wide in [(1600, 980, True), (1024, 768, False)]:
                    app.geometry(f"{w}x{h}")
                    done = gui.tk.BooleanVar(app)
                    app.update()
                    if app._cover_timer is not None:
                        app.after(220, done.set, True)
                        app.wait_variable(done)
                    self.assertEqual((app.winfo_width(), app.winfo_height()), (w, h))
                    photo = app.cover_label.image
                    self.assertEqual(app._wide_preview, wide)
                    self.assertEqual(app._description.grid_info()["column"], int(wide))
                    self.assertIs(app._cover_source, image)
                    self.assertLessEqual(photo.height(), app.cover_container.winfo_height())
                    self.assertLessEqual(photo.width(), app.cover_container.winfo_width())
                    self.assertAlmostEqual(photo.width() / photo.height(), 400 / 588, delta=.01)
                    if wide:
                        self.assertGreater(photo.height(), original)
                    else:
                        self.assertEqual(photo.height(), original)
                    self.check_controls(app)
                app._resize_preview(1100, 450)
                self.assertIsNotNone(app._cover_timer)
                app.reset_info_labels()
                self.assertIsNone(app._cover_timer)
                self.assertIsNone(app.cover_label.image)
                self.assertIsNone(app._cover_source)
            finally:
                app.destroy()

    def test_scaled_controls_and_volume_rows(self):
        for width, height, percent in (
            (1366, 768, 125), (1920, 1080, 100), (1920, 1080, 150),
            (2560, 1440, 150), (3840, 2160, 175), (3840, 2160, 200),
        ):
            with self.subTest(screen=(width, height), percent=percent):
                self.check_layout(width, height, percent)
            gc.collect()

    def check_layout(self, width, height, percent):
        area_height = height - round(48 * percent / 100)

        def area(root):
            root.attributes("-alpha", 0)
            root.tk.call("tk", "scaling", percent / 75)
            root.maxsize(width, area_height)
            return 0, 0, width, area_height

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(gui, "get_base_path", return_value=Path(tmp)), \
             patch.object(gui, "_work_area", side_effect=area), \
             patch.object(gui.Application, "setup_logging"), \
             patch.object(gui.Application, "_start_update_check"):
            app = gui.Application()
            try:
                app.update()
                self.assertLessEqual(app.winfo_width(), width)
                self.assertLessEqual(app.winfo_height(), area_height)
                self.assertEqual(app.scraper.cover_size, app.max_cover_size)
                self.assertLessEqual(app.cover_size[1], app.max_cover_size[1])
                self.check_controls(app)
                title = "很長的繁體中文分卷名稱測試 ABC 123" * 6
                app._apply_info_to_ui(NovelInfo("2", title=title, latest=title, desc=title * 8))
                app._apply_catalog_to_ui([(str(i), title) for i in range(1, 56)])
                app.set_app_state(gui.AppState.DOWNLOADING)
                app.update()
                self.check_controls(app)
                rows = []
                for tree in (app.vol_tree_id, app.vol_tree_name):
                    row = tree.bbox(tree.get_children()[0])
                    self.assertTrue(row)
                    self.assertGreater(row[3], app.volume_font.metrics("linespace"))
                    self.assertGreater(tree.winfo_height(), row[3])
                    rows.append((tree.winfo_rooty() + row[1], row[3]))
                self.assertEqual(*rows)
                self.assertGreater(app.vol_tree_name.column("name", "width"), app.volume_font.measure(title))
                self.assertLess(app.vol_tree_name.xview()[1], 1)
            finally:
                app.destroy()

    def check_controls(self, app):
        for w in (app.check_btn, app.history_btn, app.go_url_btn, *app.options, app.start_btn):
            self.assertTrue(w.winfo_ismapped(), str(w))
            self.assertGreaterEqual(w.winfo_width(), w.winfo_reqwidth(), str(w))
            self.assertGreaterEqual(w.winfo_height(), w.winfo_reqheight(), str(w))
        for w in (app.entry_url, app._preview_canvas, app.vol_tree_name, app.log_text):
            self.assertTrue(w.winfo_ismapped(), str(w))
            self.assertGreater(w.winfo_width(), app.px(60))
            self.assertGreater(w.winfo_height(), 1)
