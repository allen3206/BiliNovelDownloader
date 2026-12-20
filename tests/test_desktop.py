"""V08：真 TCP loopback、離線 HTTP 回應、可丟棄的歷史與快取。"""
import io
import json
import queue
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
import requests

import desktop
import gui
import scraper
from core import parse_book, volume_input
from publication import JobResult, Pair, preflight


def reply(content="", status=200, **headers):
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers)
    r._content = content.encode() if isinstance(content, str) else content
    r._content_consumed = True
    return r


class DesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.client = scraper.NovelScraper()

    def test_book_only(self):
        for value in ("2", "002", "http://tw.linovelib.com/novel/2", "https://tw.linovelib.com/novel/2.html"):
            book = parse_book(value)
            self.assertEqual(book.url, "https://tw.linovelib.com/novel/2.html")
            self.assertEqual(book.catalog, "https://tw.linovelib.com/novel/2/catalog")
        for value in ("", "file://foo", r"\\host\file", "https://tw.linovelib.com/novel/2/1.html",
                      "https://tw.linovelib.com/novel/2.html?x", "https://tw.linovelib.com.evil/novel/2",
                      "https://user@tw.linovelib.com/novel/2", "https://tw.linovelib.com/novel/2/catalog"):
            with self.assertRaises(ValueError, msg=value):
                parse_book(value)

    def test_volume_syntax(self):
        self.assertEqual(volume_input("1，3 - 9"), "1,3-9")
        for value in ("0", "", "1,,2", "-2", "1-", "1:3", "9" * 5000, "1-10001"):
            with self.assertRaises(ValueError):
                volume_input(value)

    def test_preview_rejects_different_book_and_excessive_input(self):
        with self.assertRaises(ValueError):
            parse_book("9" * 5000)
        with patch("scraper.requests.get", side_effect=[
            reply('<meta property="og:url" content="https://tw.linovelib.com/novel/3.html"><div id="title">錯書</div>'),
            reply('<link rel="canonical" href="/novel/3/catalog"><div class="chapter-list"></div>'),
            reply('<div class="chapter-bar"><h3>' + "卷" * 4097 + '</h3></div>'),
        ]):
            with self.assertRaises(scraper.BookMismatch):
                self.client.fetch_info("2")
            with self.assertRaises(scraper.BookMismatch):
                self.client.fetch_catalog("2")
            with self.assertRaisesRegex(ValueError, "卷名過長"):
                self.client.fetch_catalog("2")

    def test_status_vs_missing_catalog(self):
        for code, hint in ((403, "拒絕"), (429, "限流"), (503, "服務異常"), (200, "解析失敗")):
            with patch("scraper.requests.get", side_effect=lambda *a, **k: reply("blocked", code)):
                for query in (self.client.fetch_catalog, self.client.fetch_info):
                    with self.assertRaisesRegex(ValueError, hint):
                        query("2")

    def test_single_without_heading_and_empty_are_distinct(self):
        with patch("scraper.requests.get", side_effect=[
            reply('<a href="/novel/2/54.html">測試</a>'), reply('<div class="chapter-list"></div>'),
            reply('<div class="chapter-bar"><h3>这里</h3></div>'),
        ]) as request:
            self.assertEqual(self.client.fetch_catalog("https://tw.linovelib.com/novel/2"),
                             [("1", scraper.SINGLE_VOLUME)])
            self.assertEqual(request.call_args.args[0], parse_book("2").catalog)
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertEqual(self.client.fetch_catalog("2"), [])
            self.assertEqual(self.client.fetch_catalog("2"), [("1", "這裡")])

    def test_invalid_cover_does_not_block_book(self):
        with patch("scraper.requests.get", return_value=reply(
                '<meta property="og:title" content="这里"><meta property="og:image" content="http://[">')):
            self.assertEqual(self.client.fetch_info("2").title, "這裡")

    def test_cover_rechecks_every_redirect_before_request(self):
        url = "https://img.linovelib.com/test"
        with patch.object(scraper, "get_base_path", return_value=self.base), \
             patch("scraper.requests.get", side_effect=[reply(status=302, Location="/next"),
                                                        reply(status=302, Location="//evil.invalid/p")]) as get:
            for bad in ("file:///test", "https://img.linovelib.com.evil.invalid/123", "https://127.0.0.1/"):
                self.assertIsNone(self.client.download_cover(bad))
            get.assert_not_called()
            self.assertIsNone(self.client.download_cover(url, referer="2"))
            self.assertEqual(get.call_count, 2)
            for call in get.call_args_list:
                self.assertFalse(call.kwargs["allow_redirects"])
                self.assertEqual(call.kwargs["headers"]["Referer"], parse_book("2").url)

    def test_cover_limits_apply_to_cache_and_stream(self):
        url = "https://img.linovelib.com/test"
        img = io.BytesIO()
        Image.new("RGB", (40, 40)).save(img, "PNG")
        with patch.object(scraper, "get_base_path", return_value=self.base), \
             patch("scraper.requests.get", side_effect=[
                 reply(img.getvalue()), reply(img.getvalue()), reply(b"x" * 21),
                 reply(b"", **{"Content-Length": "21"})]) as get:
            self.assertIsNotNone(self.client.download_cover(url))
            with patch("scraper.MAX_COVER_PIXELS", 100):
                self.assertIsNone(self.client.download_cover(url))
            with patch("scraper.MAX_COVER_BYTES", 20):
                self.assertIsNone(self.client.download_cover(url))
                self.assertIsNone(self.client.download_cover(url))
            self.assertEqual(get.call_count, 4)

    def test_history_quarantine_and_filter(self):
        path = self.base / "history.json"
        path.write_text("{}", encoding="utf-8")
        self.assertEqual(desktop.load_history(self.base), [])
        self.assertEqual(next(self.base.glob("history.json.*.bad")).read_text(), "{}")
        path.write_text(json.dumps([42, {"title": 42, "url": "3"}, {"url": "file:", "title": "x"},
                                    {"title": "old", "url": "2"}]))
        self.assertEqual(len(desktop.load_history(self.base)), 1)
        for n in range(22):
            desktop.save_history(self.base, str(n), str(n))
        desktop.save_history(self.base, "10", "again")
        history = desktop.load_history(self.base)
        self.assertEqual(len(history), 15)
        self.assertEqual(history[0]["title"], "again")
        self.assertEqual(len({h["url"] for h in history}), 15)
        original = path.read_bytes()
        with patch("desktop.os.replace", side_effect=PermissionError):
            self.assertRaises(PermissionError, desktop.save_history, self.base, "3", "fail")
        self.assertEqual(path.read_bytes(), original)

    def test_write_probe_and_failure_before_logging(self):
        preflight(self.base)
        self.assertTrue((self.base / ".bnd-work").is_dir())
        self.assertFalse(list((self.base / "downloads/繁體").iterdir()))
        with patch("publication.tempfile.TemporaryFile", side_effect=PermissionError):
            self.assertRaises(PermissionError, preflight, self.base)

    def test_export_excludes_paths_urls_and_exception(self):
        path = self.base / "export.txt"
        result = JobResult(self.base, 1, [Pair(Path("秘密.epub"), "失敗", error="private")],
                           failure="https://secret.invalid/page")
        desktop.export_summary(path, result)
        text = path.read_text(encoding="utf-8")
        for value in ("秘密", "secret", "private", self.base.name):
            self.assertNotIn(value, text)
        self.assertRaises(FileExistsError, desktop.export_summary, path, result)


class InstanceTests(unittest.TestCase):
    def test_fragmented_handshake_and_total_timeout(self):
        for chunks, ok in (([gui._ACK[:3], gui._ACK[3:]], True),
                           ([gui._ACK[:2], b""], False), ([gui._ACK + b"extra"], False)):
            conn = Mock()
            conn.recv.side_effect = chunks
            self.assertEqual(gui._read_handshake(conn, gui._ACK), ok)
        conn = Mock()
        conn.recv.side_effect = [gui._ACK[:1], gui._ACK[1:]]
        with patch.object(gui.time, "monotonic", side_effect=[1, 1.1, 2.1]):
            self.assertFalse(gui._read_handshake(conn, gui._ACK))
        self.assertEqual(conn.recv.call_count, 1)

    def test_real_handshake_only_on_disposable_port(self):
        with patch.object(gui, "_lock_socket", None), patch.object(gui, "_SINGLE_INSTANCE_PORT", 0):
            self.assertTrue(gui.ensure_single_instance())
            listener = gui._lock_socket
            try:
                gui._SINGLE_INSTANCE_PORT = listener.getsockname()[1]
                app = Mock(events=queue.SimpleQueue())
                thread = gui._listen_for_reactivation(app)
                self.assertFalse(gui.ensure_single_instance())
                self.assertEqual(app.events.get(timeout=1), (None, "show", None))
            finally:
                listener.close()
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_unrelated_server_is_a_visible_conflict(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            def other():
                conn, _ = listener.accept()
                with conn:
                    conn.recv(32)
                    conn.sendall(b"no")
            thread = threading.Thread(target=other, daemon=True)
            thread.start()
            with patch.object(gui, "_SINGLE_INSTANCE_PORT", listener.getsockname()[1]):
                self.assertRaisesRegex(OSError, "連接埠", gui.ensure_single_instance)
            thread.join(2)
            self.assertFalse(thread.is_alive())
