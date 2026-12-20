import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import kernels
import desktop
import gui
import updater


def release(tag, **fields):
    suffix = "-cli" if tag.startswith("v0.3.") else ""
    name = f"bili_novel_packer-{tag[1:]}-x86_64-windows{suffix}.exe"
    return {"tag_name": tag, "draft": False, "assets": [{"name": name, "size": 123, "state": "uploaded"}],
            "html_url": "file:///external", **fields}


def response(data=None, code=200, more=False, etag=None):
    resp = Mock(status_code=code, headers={"ETag": etag},
                links={"next": {"url": "http://elsewhere"}} if more else {})
    resp.json.return_value = data
    return resp


class KernelTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        # Windows runner 的 TEMP 可能是 8.3 短名；模擬正式程式的已解析根目錄。
        self.base = Path(root.name).resolve()
        warning = patch.object(gui.messagebox, "showwarning",
                               side_effect=lambda title, msg: self.fail(f"{title}: {msg}"))
        warning.start()
        self.addCleanup(warning.stop)
        self.folder = self.base / "tools"
        self.folder.mkdir()
        self.path = self.folder / kernels.active_kernel()["filename"]
        self.rows = kernels.load_kernels()
        # 測試資料固定把目前基準排首列，正式清單不必依順序選核。
        self.rows.sort(key=lambda row: row["filename"] != self.path.name)
        self.manifest = self.base / "kernels.json"
        self.manifest.write_text(json.dumps(self.rows))
        p = patch.object(kernels, "get_resource_path", return_value=self.manifest)
        p.start()
        self.addCleanup(p.stop)

    def test_exact_cli_only_and_hash(self):
        with self.assertRaisesRegex(ValueError, "缺少"):
            kernels.find_downloader_exe(self.base)
        self.path.write_bytes(b"fake")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            kernels.find_downloader_exe(self.base)
        self.rows[0]["sha256"] = hashlib.sha256(b"fake").hexdigest()
        self.manifest.write_text(json.dumps(self.rows))
        self.assertEqual(kernels.find_downloader_exe(self.base), self.path)
        self.path.write_bytes(b"fakd")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            kernels.find_downloader_exe(self.base)

    def test_renamed_wrong_platform_candidate_and_tui(self):
        for name in ("renamed.exe", self.path.name.replace("x86_64", "arm64"),
                     self.rows[-1]["filename"], self.rows[-1]["filename"].replace("-cli", "-tui")):
            with self.subTest(name=name):
                (self.folder / name).touch()
                with self.assertRaises(ValueError):
                    kernels.find_downloader_exe(self.base)
                (self.folder / name).unlink()

    def test_snapshot_must_still_match_before_run(self):
        self.path.write_bytes(b"old")
        self.rows[0]["sha256"] = hashlib.sha256(b"old").hexdigest()
        self.manifest.write_text(json.dumps(self.rows))
        original = kernels.inspect_kernel(self.base)
        self.rows[0]["sha256"] = hashlib.sha256(b"new").hexdigest()
        self.manifest.write_text(json.dumps(self.rows))
        self.path.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "設定變更"):
            kernels.find_downloader_exe(self.base, snapshot=original)

    def test_candidate_requires_confirmation_and_never_changes_packaging(self):
        row = self.rows[-1]
        path = self.folder / row["filename"]
        path.write_bytes(b"candidate")
        row["sha256"] = hashlib.sha256(b"candidate").hexdigest()
        self.manifest.write_text(json.dumps(self.rows))
        with patch.object(gui, "get_base_path", return_value=self.base):
            app = Mock()
            app._ask_kernel.return_value = (False, True)
            self.assertIsNone(gui.Application._choose_kernel(app))
            self.assertFalse(app.confirming)
            app._ask_kernel.return_value = (True, False)
            once = gui.Application._choose_kernel(app)
            self.assertFalse(once.is_default)
            self.assertEqual(kernels.find_downloader_exe(self.base, snapshot=once), path)
            self.assertFalse(desktop.trusts_kernel(self.base, once.sha256))
            app._ask_kernel.return_value = (True, True)
            self.assertEqual(gui.Application._choose_kernel(app), once)
            self.assertEqual(gui.Application._choose_kernel(app), once)
            self.assertEqual(app._ask_kernel.call_count, 3)
            with self.assertRaisesRegex(ValueError, "預設"):
                kernels.find_downloader_exe(self.base)
            desktop.remember_kernel(self.base, None)
            self.assertFalse(desktop.trusts_kernel(self.base, once.sha256))
            row["status"] = "disabled"
            self.manifest.write_text(json.dumps(self.rows))
            with self.assertRaisesRegex(ValueError, "停用"):
                kernels.find_downloader_exe(self.base, snapshot=once)

    def test_unknown_cli_changed_hash_requires_new_confirmation(self):
        path = self.folder / "bili_novel_packer-1.2.3-beta-x86_64-windows-cli.exe"
        # 只有用來辨識平台的合成標頭，不啟動任何程式。
        data = bytearray(158)
        data[:2], data[60] = b"MZ", 64
        data[64:70] = b"PE\0\0\x64\x86"
        data[88:90] = b"\x0b\x02"
        path.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "主控台"):
            kernels.inspect_kernel(self.base)
        data[156] = 3
        path.write_bytes(data)
        app = Mock()
        app._ask_kernel.side_effect = [(True, True), (False, False)]
        with patch.object(gui, "get_base_path", return_value=self.base):
            old = gui.Application._choose_kernel(app)
            self.assertEqual(old.version, "1.2.3-beta")
            self.assertEqual(kernels.find_downloader_exe(self.base, snapshot=old), path)
            with patch.object(updater, "check_target", return_value={}):
                self.assertIn("已記住", updater.check_updates(self.base)["packer"]["detail"])
            path.write_bytes(data + b"new")
            with self.assertRaisesRegex(ValueError, "設定變更"):
                kernels.find_downloader_exe(self.base, snapshot=old)
            self.assertIsNone(gui.Application._choose_kernel(app))
            self.assertEqual(app._ask_kernel.call_count, 2)

    def test_known_wrong_hash_cannot_be_remembered(self):
        self.path.write_bytes(b"changed")
        desktop.remember_kernel(self.base, hashlib.sha256(b"changed").hexdigest())
        app = Mock()
        with patch.object(gui, "get_base_path", return_value=self.base), \
             patch.object(gui.messagebox, "showwarning") as warn:
            self.assertIsNone(gui.Application._choose_kernel(app))
            self.assertIn("SHA-256", warn.call_args.args[1])
            app._ask_kernel.assert_not_called()

    def test_multiple_never_depends_on_listing_order(self):
        for names in ((self.path.name, "u-tui.exe"), ("u-tui.exe", self.path.name)):
            for name in names:
                (self.folder / name).touch()
            with self.assertRaisesRegex(ValueError, "多個"):
                kernels.find_downloader_exe(self.base)
            for name in names:
                (self.folder / name).unlink()

    def test_approval_missing_duplicate_or_invalid(self):
        self.manifest.unlink()
        with self.assertRaises(ValueError):
            kernels.active_kernel()
        for rows in ([], self.rows * 2, [{**self.rows[0], "verified_on": None}],
                     [{**self.rows[0], "sha256": "f"}], [{**self.rows[0], "interface": "tui"}],
                     [{**self.rows[0], "filename": "../exe"}], self.rows[1:]):
            self.manifest.write_text(json.dumps(rows))
            with self.assertRaises(ValueError):
                kernels.active_kernel()

    def test_release_requires_explicit_approval(self):
        self.rows[0]["status"] = "baseline"
        self.manifest.write_text(json.dumps(self.rows))
        with self.assertRaises(ValueError):
            kernels.active_kernel(release=True)
        self.rows[0]["status"] = "disabled"
        self.rows[-1].update(status="approved", verified_on="2026-12-19")
        self.manifest.write_text(json.dumps(self.rows))
        self.assertEqual(kernels.active_kernel(release=True), self.rows[-1])


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        updater._cache.clear()
        self.addCleanup(updater._cache.clear)
        patcher = patch.object(updater.requests, "get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, local="0.2.50"):
        return updater.check_target(updater.PACKER_REPO, local)

    def test_version_order_and_complete_filename(self):
        sequence = ("0.2.50", "v0.2.52", "0.3.0-alpha", "v0.3.0")
        for left, right in zip(sequence, sequence[1:]):
            self.assertTrue(updater.is_newer(right, left))
            self.assertFalse(updater.is_newer(left, right))
        self.assertIsNone(updater.is_newer("0.3.0-beta", "0.2.50"))
        name = Path(release("v0.3.0-alpha")["assets"][0]["name"])
        self.assertEqual(updater.get_local_packer_version(name), "0.3.0-alpha")

    def test_sort_all_pages_ignore_draft_and_untrusted_links(self):
        self.get.side_effect = [
            response([release("v0.2.52"), release("v0.2.50"), release("v1.2.3", draft=True)], more=True),
            response([release("v0.3.0-alpha", prerelease=True)]),
        ]
        r = self.check()
        self.assertEqual((r["latest"], r["status"], r["url"]), ("v0.3.0-alpha", "candidate", None))
        self.assertIn("尚無已驗證更新", updater.update_text(r))
        self.assertIn("預發布", updater.update_text(r))
        self.assertTrue(self.get.call_args.args[0].endswith("/releases?per_page=100&page=2"))
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_same_version_stable_wins(self):
        self.get.return_value = response([release("v0.3.0"), release("v0.3.0-alpha")])
        self.assertEqual(self.check()["latest"], "v0.3.0")

    def test_absent_cli_unknown_and_failure_are_not_latest(self):
        for data, status in (
            (response([]), "empty"),
            (response([release("v0.2.52", assets=[])]), "incomplete"),
            (response([release("v0.2.52", assets=[{"name": "wrong-tui.exe"}])]), "incomplete"),
            (response([release("v0.2.50"), release("beta")]), "unknown"),
            (response(code=429), "ratelimit"),
            (requests.Timeout(), "network"),
        ):
            self.get.side_effect = [data]
            self.assertEqual(self.check()["status"], status)
        self.get.side_effect = [response([release("v0.2.50")], more=True), response(code=403)]
        self.assertEqual(self.check()["status"], "ratelimit")

    def test_incomplete_or_ambiguous_asset_is_not_an_update(self):
        item = release("v0.2.52")
        asset = item["assets"][0]
        for assets in ([asset, asset], [{"name": asset["name"]}], [dict(asset, size=True)],
                       [dict(asset, state="pending")], [dict(asset, size=0)]):
            self.get.return_value = response([dict(item, assets=assets)])
            result = self.check()
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["url"])

    def test_etag_and_absent_local_version(self):
        self.get.side_effect = [response([release("v0.2.52")], etag='"one"'), response(code=304)]
        self.assertEqual(self.check()["latest"], "v0.2.52")
        self.assertEqual(self.check(None)["status"], "no_local")
        self.assertEqual(self.get.call_args.kwargs["headers"]["If-None-Match"], '"one"')

    def test_app_is_independent_of_local_selection_and_remote_url(self):
        self.get.side_effect = [response(release("v99.0.0")), response([release("v0.2.50")])]
        with patch.object(updater, "inspect_kernel", side_effect=ValueError("兩顆核心")):
            results = updater.check_updates(Path("."))
        self.assertEqual(results["app"]["url"], f"https://github.com/{updater.APP_REPO}/releases/tag/v99.0.0")
        self.assertIn("兩顆核心", updater.update_text(results["packer"]))
        self.assertEqual(results["packer"]["latest"], "v0.2.50")
        self.get.side_effect = [response(release("v99.0.0/.."))]
        self.assertIsNone(updater.check_target(updater.APP_REPO, "1.2.3")["url"])
